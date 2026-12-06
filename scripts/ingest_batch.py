"""Upload PDFs (or generate N synthetic policy PDFs) and wait for ingestion completion.

Examples:
    python scripts/ingest_batch.py acme admin@acme.test "a long dev password" --generate 100
    python scripts/ingest_batch.py acme admin@acme.test "a long dev password" --dir ./pdfs
"""

import argparse
import os
import sys
import time
from pathlib import Path

import httpx
import pymupdf

BASE = os.environ.get("NYAYA_URL", "http://127.0.0.1:8000")


def _synthetic_policy_pdf(index: int) -> tuple[str, bytes]:
    doc = pymupdf.open()
    try:
        p1 = doc.new_page()
        p1.insert_text(
            (72, 72),
            f"IRDAI Standard Health Policy Wording #{index:03d}\n"
            f"Section 1.1 Coverage: Hospitalization expenses up to INR {5 + (index % 10)},00,000.\n"
            f"Section 4.2 Exclusion: Pre-existing diseases subject to 24-month waiting period.",
        )
        return f"irdai_policy_{index:03d}.pdf", bytes(doc.tobytes())
    finally:
        doc.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tenant")
    parser.add_argument("email")
    parser.add_argument("password")
    parser.add_argument("--dir", type=Path, help="Folder of PDFs to upload")
    parser.add_argument("--generate", type=int, default=0, help="Generate N synthetic PDFs")
    parser.add_argument("--chunk-size", type=int, default=20, help="Files per POST /documents")
    args = parser.parse_args()

    files_to_send: list[tuple[str, bytes]] = []
    if args.dir:
        for path in sorted(args.dir.glob("*.pdf")):
            files_to_send.append((path.name, path.read_bytes()))
    if args.generate > 0:
        for idx in range(1, args.generate + 1):
            files_to_send.append(_synthetic_policy_pdf(idx))
    if not files_to_send:
        sys.exit("Provide --dir <folder> or --generate <N>")

    with httpx.Client(base_url=BASE, timeout=60) as http:
        login_res = http.post(
            "/auth/login",
            json={"tenant": args.tenant, "email": args.email, "password": args.password},
        )
        if login_res.status_code != 200:
            sys.exit(f"Login failed ({login_res.status_code}): {login_res.text}")
        token = login_res.json()["access_token"]
        headers = {"Authorization": f"Bearer {token}"}

        batch_ids: list[str] = []
        t0 = time.perf_counter()
        for start in range(0, len(files_to_send), args.chunk_size):
            batch_slice = files_to_send[start : start + args.chunk_size]
            multipart = [
                ("files", (name, data, "application/pdf")) for name, data in batch_slice
            ]
            resp = http.post("/documents", headers=headers, files=multipart)
            if resp.status_code != 202:
                sys.exit(f"Upload failed ({resp.status_code}): {resp.text}")
            body = resp.json()
            batch_ids.append(body["id"])
            print(f"Uploaded batch {body['id']} ({len(batch_slice)} files)")

        pending = set(batch_ids)
        while pending:
            for bid in list(pending):
                b_resp = http.get(f"/batches/{bid}", headers=headers)
                b_resp.raise_for_status()
                items = b_resp.json()["items"]
                unfinished = 0
                for item in items:
                    if item["outcome"] == "new" and item["document_id"]:
                        d_resp = http.get(f"/documents/{item['document_id']}", headers=headers)
                        d_resp.raise_for_status()
                        if d_resp.json()["status"] not in {"ready", "failed", "rejected"}:
                            unfinished += 1
                if unfinished == 0:
                    pending.remove(bid)
            if pending:
                time.sleep(1.5)

        elapsed = time.perf_counter() - t0
        print(
            f"Done: {len(files_to_send)} PDFs processed across "
            f"{len(batch_ids)} batches in {elapsed:.1f}s"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())