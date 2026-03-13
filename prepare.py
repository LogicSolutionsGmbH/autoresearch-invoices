"""
One-time data preparation for autoresearch-invoices experiments.
Exports company registry and labeled invoices from MSSQL, downloads
original files from S3, converts to markdown, and splits into
train/val/test.

Usage:
    python prepare.py                  # full prep (export + download + convert + split)
    python prepare.py --stage export   # just export from MSSQL
    python prepare.py --stage download # just download from S3
    python prepare.py --stage convert  # just convert files to markdown
    python prepare.py --stage split    # just re-split existing data
    python prepare.py --stage stats    # print dataset statistics

Data is stored in ./data/.
"""

import os
import sys
import json
import random
import argparse
import subprocess
from pathlib import Path

import pyodbc

# ---------------------------------------------------------------------------
# Constants (fixed, do not modify)
# ---------------------------------------------------------------------------

DATA_DIR = Path(__file__).parent / "data"
COMPANIES_FILE = DATA_DIR / "companies.jsonl"
INVOICES_FILE = DATA_DIR / "invoices.jsonl"
MARKDOWN_DIR = DATA_DIR / "markdown"
ORIGINALS_DIR = DATA_DIR / "originals"

TRAIN_FILE = DATA_DIR / "split_train.jsonl"
VAL_FILE = DATA_DIR / "split_val.jsonl"
TEST_FILE = DATA_DIR / "split_test.jsonl"

SPLIT_RATIOS = (0.70, 0.15, 0.15)  # train, val, test
RANDOM_SEED = 42

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

def get_connection() -> pyodbc.Connection:
    server = os.environ["MSSQL_SERVER"]
    database = os.environ["MSSQL_DATABASE"]
    user = os.environ["MSSQL_USER"]
    password = os.environ["MSSQL_PASSWORD"]
    driver = os.environ.get("MSSQL_DRIVER", "ODBC Driver 18 for SQL Server")
    conn_str = (
        f"DRIVER={{{driver}}};"
        f"SERVER={server};"
        f"DATABASE={database};"
        f"UID={user};"
        f"PWD={password};"
        f"TrustServerCertificate=yes;"
    )
    return pyodbc.connect(conn_str)

# ---------------------------------------------------------------------------
# Data export
# ---------------------------------------------------------------------------

COMPANY_REGISTRY_SQL = """\
SELECT
    d.cd_identityDirectorio          AS entity_id,
    d.nb_nombreDirectorio            AS entity_name,
    dd.cd_identityDirectorioDireccion AS address_id,
    dd.tx_direccionDirectorio        AS full_address,
    dd.tx_calle                      AS street,
    dd.tx_municipio                  AS city,
    dd.tx_codigoPostal               AS postcode,
    dd.tx_estado                     AS state,
    ps.tx_acronimoPais               AS country_code,
    dt.tx_taxId                      AS tax_id,
    dt.tx_EORI                       AS eori,
    dd.cd_identityTenant             AS tenant_id
FROM dbo.TCSch_Directorio d
LEFT JOIN dbo.TCSch_DirectorioDireccion dd
    ON dd.cd_identityDirectorio = d.cd_identityDirectorio
    AND dd.st_estatus = 'A'
LEFT JOIN dbo.TCSch_Pais ps
    ON ps.cd_identityPais = dd.cd_identityPais
LEFT JOIN dbo.TCSch_DirectorioTaxId dt
    ON dt.cd_identityDirectorio = d.cd_identityDirectorio
    AND dt.st_estatus = 'A'
WHERE d.st_estatus = 'A'
"""

LABELED_INVOICES_SQL = """\
SELECT
    dr.cd_identityDirectorio         AS recipient_id,
    d2.nb_nombreDirectorio           AS recipient_name,
    dt1.tx_taxId                     AS recipient_taxid,
    f.cd_identityDirectorio          AS issuer_id,
    d1.nb_nombreDirectorio           AS issuer_name,
    f.cd_identityDirectorioDireccion AS issuer_address_id,
    dd.tx_direccionDirectorio        AS issuer_address,
    dt2.tx_taxId                     AS issuer_taxid,
    f.cd_identityFacturaFproMex      AS invoice_id,
    da.tx_rutaDocumento              AS s3_path,
    f.cd_identityTenant              AS tenant_id
FROM dbo.TESch_FacturaFproMex f
INNER JOIN dbo.TCSch_DatosRFC dr
    ON dr.cd_identityDatosRFC = f.cd_identityTenant
INNER JOIN dbo.TCSch_Directorio d1
    ON d1.cd_identityDirectorio = f.cd_identityDirectorio
INNER JOIN dbo.TCSch_Directorio d2
    ON d2.cd_identityDirectorio = dr.cd_identityDirectorio
INNER JOIN dbo.TCSch_DirectorioDireccion dd
    ON dd.cd_identityDirectorioDireccion = f.cd_identityDirectorioDireccion
INNER JOIN dbo.TESch_DocumentoAsociado da
    ON da.cd_identityFacturaFproMex = f.cd_identityFacturaFproMex
INNER JOIN dbo.TCSch_DirectorioTaxId dt1
    ON dt1.cd_identityDirectorio = dr.cd_identityDirectorio
    AND dt1.cd_identityTenant = dr.cd_identityDatosRFC
INNER JOIN dbo.TCSch_DirectorioTaxId dt2
    ON dt2.cd_identityDirectorio = f.cd_identityDirectorio
    AND dt2.cd_identityTenant = dr.cd_identityDatosRFC
WHERE MONTH(da.ts_fechaHora) = 6
  AND YEAR(da.ts_fechaHora) = 2025
"""


def export_data():
    """Export company registry and labeled invoices from MSSQL to local JSONL."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = get_connection()
    cursor = conn.cursor()

    print("Exporting company registry...")
    cursor.execute(COMPANY_REGISTRY_SQL)
    columns = [col[0] for col in cursor.description]
    count = 0
    with open(COMPANIES_FILE, "w", encoding="utf-8") as f:
        for row in cursor.fetchall():
            record = {columns[i]: (str(v) if v is not None else None) for i, v in enumerate(row)}
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
            count += 1
    print(f"  {count} company rows -> {COMPANIES_FILE}")

    print("Exporting labeled invoices...")
    cursor.execute(LABELED_INVOICES_SQL)
    columns = [col[0] for col in cursor.description]
    count = 0
    with open(INVOICES_FILE, "w", encoding="utf-8") as f:
        for row in cursor.fetchall():
            record = {columns[i]: (str(v) if v is not None else None) for i, v in enumerate(row)}
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
            count += 1
    print(f"  {count} labeled invoices -> {INVOICES_FILE}")

    cursor.close()
    conn.close()


def download_files():
    """Download original invoice files from S3 using AWS CLI."""
    ORIGINALS_DIR.mkdir(parents=True, exist_ok=True)

    with open(INVOICES_FILE, "r", encoding="utf-8") as f:
        invoices = [json.loads(line) for line in f]

    bucket = os.environ["S3_BUCKET"]
    prefix = os.environ.get("S3_PREFIX", "").rstrip("/")

    total = len(invoices)
    downloaded = 0
    skipped = 0

    for i, inv in enumerate(invoices):
        s3_path = inv.get("s3_path")
        if not s3_path:
            skipped += 1
            continue

        ext = Path(s3_path).suffix or ".bin"
        local_path = ORIGINALS_DIR / f"{inv['invoice_id']}{ext}"

        if local_path.exists():
            skipped += 1
            continue

        s3_uri = f"s3://{bucket}/{prefix}/{s3_path}" if prefix else f"s3://{bucket}/{s3_path}"

        try:
            subprocess.run(
                ["aws", "s3", "cp", s3_uri, str(local_path)],
                check=True, capture_output=True,
            )
            downloaded += 1
        except subprocess.CalledProcessError as e:
            print(f"  WARN: Failed to download {s3_uri}: {e.stderr.decode()[:200]}")

        if (i + 1) % 100 == 0:
            print(f"  Progress: {i + 1}/{total} (downloaded={downloaded}, skipped={skipped})")

    print(f"  {downloaded} downloaded, {skipped} skipped, {total} total -> {ORIGINALS_DIR}")


def convert_files():
    """Convert original invoice files to markdown using markitdown."""
    from markitdown import MarkItDown

    MARKDOWN_DIR.mkdir(parents=True, exist_ok=True)
    converter = MarkItDown()

    originals = sorted(ORIGINALS_DIR.glob("*"))
    total = len(originals)
    converted = 0
    failed = 0

    for i, original in enumerate(originals):
        md_path = MARKDOWN_DIR / f"{original.stem}.md"
        if md_path.exists():
            continue

        try:
            result = converter.convert(str(original))
            md_path.write_text(result.text_content, encoding="utf-8")
            converted += 1
        except Exception as e:
            print(f"  WARN: Failed to convert {original.name}: {e}")
            md_path.write_text(f"[CONVERSION_FAILED: {e}]", encoding="utf-8")
            failed += 1

        if (i + 1) % 100 == 0:
            print(f"  Progress: {i + 1}/{total} (converted={converted}, failed={failed})")

    print(f"  {converted} converted, {failed} failed -> {MARKDOWN_DIR}")


def split_data():
    """Split labeled invoices into train/val/test, ensuring markdown exists."""
    with open(INVOICES_FILE, "r", encoding="utf-8") as f:
        invoices = [json.loads(line) for line in f]

    valid = []
    for inv in invoices:
        md_path = MARKDOWN_DIR / f"{inv['invoice_id']}.md"
        if md_path.exists():
            content = md_path.read_text(encoding="utf-8")
            if not content.startswith("[CONVERSION_FAILED"):
                inv["markdown_path"] = str(md_path)
                valid.append(inv)

    print(f"  {len(valid)} invoices with valid markdown (of {len(invoices)} total)")

    random.seed(RANDOM_SEED)
    random.shuffle(valid)

    n = len(valid)
    train_end = int(n * SPLIT_RATIOS[0])
    val_end = train_end + int(n * SPLIT_RATIOS[1])

    splits = {
        TRAIN_FILE: valid[:train_end],
        VAL_FILE: valid[train_end:val_end],
        TEST_FILE: valid[val_end:],
    }

    for path, data in splits.items():
        with open(path, "w", encoding="utf-8") as f:
            for record in data:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")
        print(f"  {len(data)} records -> {path}")


# ---------------------------------------------------------------------------
# Runtime utilities (imported by resolve.py)
# ---------------------------------------------------------------------------

def load_split(split: str) -> list[dict]:
    """Load a data split. split must be 'train', 'val', or 'test'."""
    path = {"train": TRAIN_FILE, "val": VAL_FILE, "test": TEST_FILE}[split]
    with open(path, "r", encoding="utf-8") as f:
        return [json.loads(line) for line in f]


def load_company_registry() -> list[dict]:
    """Load the full company registry."""
    with open(COMPANIES_FILE, "r", encoding="utf-8") as f:
        return [json.loads(line) for line in f]


# ---------------------------------------------------------------------------
# Evaluation (DO NOT CHANGE — this is the fixed metric)
# ---------------------------------------------------------------------------

def evaluate(predictions: list[dict]) -> dict:
    """
    Evaluate entity resolution predictions against ground truth.

    Each prediction dict must contain:
        invoice_id:                  str
        predicted_issuer_id:         int | None
        predicted_recipient_id:      int | None
        predicted_issuer_address_id: int | None
        issuer_confidence:           float (0-100)
        recipient_confidence:        float (0-100)
        confidence_threshold:        float

    Predictions with confidence >= threshold are "auto-resolved".
    Predictions below threshold are "escalated" (sent to human review).

    Returns a dict with all metrics.
    """
    val = load_split("val")
    truth = {str(inv["invoice_id"]): inv for inv in val}

    total = 0
    issuer_correct = 0
    issuer_auto_correct = 0
    issuer_auto_wrong = 0
    issuer_escalated = 0
    recipient_correct = 0
    recipient_auto_correct = 0
    recipient_auto_wrong = 0
    recipient_escalated = 0
    address_correct = 0
    address_auto_total = 0
    both_correct = 0
    cost_total = 0.0

    for pred in predictions:
        inv_id = str(pred["invoice_id"])
        if inv_id not in truth:
            continue

        gt = truth[inv_id]
        threshold = pred.get("confidence_threshold", 80.0)
        total += 1
        cost_total += pred.get("cost_usd", 0.0)

        # --- Issuer ---
        issuer_match = (
            pred.get("predicted_issuer_id") is not None
            and str(pred["predicted_issuer_id"]) == str(gt["issuer_id"])
        )
        issuer_conf = pred.get("issuer_confidence", 0.0)

        if issuer_conf >= threshold:
            if issuer_match:
                issuer_auto_correct += 1
                issuer_correct += 1
            else:
                issuer_auto_wrong += 1
        else:
            issuer_escalated += 1
            if issuer_match:
                issuer_correct += 1

        # --- Recipient ---
        recipient_match = (
            pred.get("predicted_recipient_id") is not None
            and str(pred["predicted_recipient_id"]) == str(gt["recipient_id"])
        )
        recipient_conf = pred.get("recipient_confidence", 0.0)

        if recipient_conf >= threshold:
            if recipient_match:
                recipient_auto_correct += 1
                recipient_correct += 1
            else:
                recipient_auto_wrong += 1
        else:
            recipient_escalated += 1
            if recipient_match:
                recipient_correct += 1

        # --- Issuer address ---
        if issuer_conf >= threshold:
            address_auto_total += 1
            address_match = (
                pred.get("predicted_issuer_address_id") is not None
                and str(pred["predicted_issuer_address_id"]) == str(gt["issuer_address_id"])
            )
            if address_match:
                address_correct += 1

        # --- Both correct ---
        if issuer_match and recipient_match:
            both_correct += 1

    if total == 0:
        print("ERROR: No predictions matched validation set invoice IDs.")
        return {}

    issuer_auto_total = issuer_auto_correct + issuer_auto_wrong
    recipient_auto_total = recipient_auto_correct + recipient_auto_wrong

    return {
        "total_invoices": total,
        "issuer_accuracy": round(issuer_correct / total * 100, 2),
        "recipient_accuracy": round(recipient_correct / total * 100, 2),
        "both_correct_pct": round(both_correct / total * 100, 2),
        "issuer_auto_rate": round(issuer_auto_total / total * 100, 2) if total else 0,
        "recipient_auto_rate": round(recipient_auto_total / total * 100, 2) if total else 0,
        "issuer_auto_precision": round(issuer_auto_correct / issuer_auto_total * 100, 2) if issuer_auto_total else 0,
        "recipient_auto_precision": round(recipient_auto_correct / recipient_auto_total * 100, 2) if recipient_auto_total else 0,
        "issuer_silent_errors": issuer_auto_wrong,
        "recipient_silent_errors": recipient_auto_wrong,
        "silent_error_rate": round((issuer_auto_wrong + recipient_auto_wrong) / (2 * total) * 100, 3) if total else 0,
        "issuer_escalation_rate": round(issuer_escalated / total * 100, 2) if total else 0,
        "recipient_escalation_rate": round(recipient_escalated / total * 100, 2) if total else 0,
        "address_accuracy": round(address_correct / address_auto_total * 100, 2) if address_auto_total else 0,
        "total_cost_usd": round(cost_total, 4),
        "avg_cost_per_invoice": round(cost_total / total, 6) if total else 0,
    }


def print_metrics(metrics: dict):
    """Print metrics in the standard format for grep extraction."""
    print("---")
    for key, value in metrics.items():
        print(f"{key}:{' ' * max(1, 26 - len(key))}{value}")


# ---------------------------------------------------------------------------
# Stats
# ---------------------------------------------------------------------------

def print_stats():
    print("\n=== Dataset Statistics ===\n")
    for label, path in [("Companies", COMPANIES_FILE), ("Invoices", INVOICES_FILE)]:
        if path.exists():
            with open(path, "r", encoding="utf-8") as f:
                count = sum(1 for _ in f)
            print(f"{label}: {count} records")
        else:
            print(f"{label}: NOT EXPORTED YET")

    if ORIGINALS_DIR.exists():
        print(f"Original files: {len(list(ORIGINALS_DIR.glob('*')))}")
    else:
        print("Original files: NOT DOWNLOADED YET")

    if MARKDOWN_DIR.exists():
        md_files = list(MARKDOWN_DIR.glob("*.md"))
        failed = sum(1 for f in md_files if f.read_text(encoding="utf-8").startswith("[CONVERSION_FAILED"))
        print(f"Markdown files: {len(md_files)} ({failed} failed conversions)")
    else:
        print("Markdown files: NOT CONVERTED YET")

    for label, path in [("Train", TRAIN_FILE), ("Val", VAL_FILE), ("Test", TEST_FILE)]:
        if path.exists():
            with open(path, "r", encoding="utf-8") as f:
                print(f"{label} split: {sum(1 for _ in f)} records")
        else:
            print(f"{label} split: NOT SPLIT YET")

    if INVOICES_FILE.exists():
        with open(INVOICES_FILE, "r", encoding="utf-8") as f:
            invoices = [json.loads(line) for line in f]
        issuers = {inv["issuer_id"] for inv in invoices}
        recipients = {inv["recipient_id"] for inv in invoices}
        print(f"\nUnique issuers: {len(issuers)}")
        print(f"Unique recipients: {len(recipients)}")
        print(f"Unique entities total: {len(issuers | recipients)}")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

STAGES = {
    "export": export_data,
    "download": download_files,
    "convert": convert_files,
    "split": split_data,
    "stats": print_stats,
}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Prepare data for autoresearch-invoices")
    parser.add_argument("--stage", choices=list(STAGES.keys()),
                        help="Run a specific stage. If omitted, runs the full pipeline.")
    args = parser.parse_args()

    if args.stage:
        print(f"\n=== Running stage: {args.stage} ===\n")
        STAGES[args.stage]()
    else:
        for name, fn in STAGES.items():
            if name == "stats":
                continue
            print(f"\n=== Stage: {name} ===\n")
            fn()
        print()
        print_stats()

    print("\nDone! Ready to resolve.")
