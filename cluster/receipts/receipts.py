"""Save a receipt to S3 every few seconds."""

import json
import os
import signal
import sys
import time

import boto3

BUCKET = os.environ["RECEIPTS_BUCKET"]


def save() -> None:
    # A new session each time, so a change to the pod's AWS role shows up now
    # and not when the old credentials expire an hour later.
    s3 = boto3.Session().client("s3")
    body = json.dumps({"order": 1001, "saved_at": time.time()})
    s3.put_object(Bucket=BUCKET, Key="receipts/latest.json", Body=body)


signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
print("receipts started", flush=True)
while True:
    try:
        save()
        print(f"saved receipt to s3://{BUCKET}", flush=True)
    except Exception as exc:  # noqa: BLE001 - keep trying, whatever went wrong
        print(f"ERROR could not save receipt to s3://{BUCKET}: {exc}", flush=True)
    time.sleep(5)
